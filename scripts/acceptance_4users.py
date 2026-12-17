"""4-user acceptance test: N simulated users chat with streaming and think time.

Each user holds a multi-turn conversation (the last few turns go back as history),
streams every answer, then "reads and types" for a random think time before the
next message. Pass rules (Phase 9 rehearsal step 3):
  0 errors (non-200 other than 429, error events, broken streams), 0 timeouts,
  0 per-user 429s, and client-side TTFT p95 < --ttft-p95-ms (default 1000).

  python3 scripts/acceptance_4users.py --url http://$ALB_DNS --duration 600
  --api ui (what the chat UI sends, one signed-in account per user):
  ACCEPT_TOKEN_FILE=<file: one access token per line> python3 scripts/acceptance_4users.py \
      --api ui --url http://<host> --model smart
      # per user: GET /v1/me -> the model the UI would send (smart only where the
      # pool exists, the UI's effectiveModel) and the max_tokens cap; POST
      # /v1/conversations; then POST /v1/conversations/{id}/messages {content,
      # max_tokens, stream: true, model} per turn (history lives on the server).
      # Like the UI (frontend/src/lib/useChat.ts), page load also lists conversations,
      # and after every turn it re-reads the conversation and GET /v1/me. None of
      # these calls a model or takes an admission slot (titles are word-based, no
      # model; retry is a manual button), so the ONLY model request per turn is the
      # message POST. A failed side request counts as an error (the user sees it).
  ALB_DNS=<host>/g/<token> python3 scripts/acceptance_4users.py      # the grader URL (grader tier)
  ACCEPT_API_KEYS=k1,k2,k3,k4 python3 scripts/acceptance_4users.py --url http://<host>
      # real users: one API key per user (Authorization: Bearer), their own tier's limits
Overflow (more users than smart slots; local: the hidden dev accounts load-1..6, tier-pro):
  python3 scripts/ui_tokens.py dev --users load-1,load-2,load-3,load-4,load-5,load-6 --out <tokens>
  python3 scripts/acceptance_4users.py --api ui --token-file <tokens> --users 6 --model smart \
      --overflow --think-min-s 1 --think-max-s 4 --duration 300
  Smart full -> the gateway answers with fast (gpu_fallback=cpu, fallback_reason "full"); the UI
  badge says "Smart busy - answered by Fast". --overflow grades: 0 errors, 0 timeouts, 0 429s
  of either kind, at least one "full" fallback (the overflow really happened), and no fallback
  for any other reason. TTFT is recorded, not graded (fast answers on CPU are slower).
A 429 is "rate_limited" (this user's limit) or "overloaded" (admission: both pools full); both fail.
Results: --out DIR/{requests.jsonl,summary.json,summary.txt}; the URL token is redacted.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx

GRADER_SEGMENT = re.compile(r"/g/[A-Za-z0-9_\-]+")

# Short, varied questions a course user would type; follow-ups keep the conversation going.
OPENERS = [
    "What is the difference between a process and a thread?",
    "Explain what a load balancer does in two sentences.",
    "Give me three tips for writing a clear email to a professor.",
    "What is a cache hit ratio and why does it matter?",
    "Summarize what DNS does for a beginner.",
    "How does a hash map handle collisions?",
    "What is backpressure in a distributed system?",
    "Write a haiku about debugging at night.",
]
FOLLOW_UPS = [
    "Can you give a concrete example?",
    "Explain that more simply.",
    "What is a common mistake people make with that?",
    "How would I test that?",
    "Summarize your answer in one sentence.",
]


@dataclass
class Outcome:
    user: str
    turn: int
    started: float
    status: int | None
    ttft_ms: float | None
    total_ms: float
    output_tokens: int | None
    kind: str  # ok | rate_limited | overloaded | timeout | http_error | stream_error | client_error
    detail: str = ""
    model_sent: str | None = None
    model_answered: str | None = None  # the done event's "model" (ui api, or chat with a model)
    fallback: str | None = None  # the done event's fallback_reason when fast answered for smart
    side: str | None = None  # ui api: a non-model request the UI makes ("GET /v1/me"); None = a model turn


def redact(text: str) -> str:
    return GRADER_SEGMENT.sub("/g/<token>", text)


async def one_request(client: httpx.AsyncClient, url: str, user: str, turn: int, messages: list[dict[str, str]],
                      max_tokens: int, model: str | None, timeout_s: float, path: str = "/v1/chat"
                      ) -> tuple[Outcome, str]:
    """chat api (path /v1/chat): the professor's body with the client's history. ui api (path
    /v1/conversations/{id}/messages): the UI's body, only the newest user message."""
    if path == "/v1/chat":
        body: dict[str, Any] = {"messages": messages, "max_tokens": max_tokens, "stream": True, "user_id": user}
        if model:
            body["model"] = model
    else:
        body = {"content": messages[-1]["content"], "max_tokens": max_tokens, "stream": True,
                "model": model or "fast"}
    start = time.monotonic()
    started = time.time()
    ttft = None
    text, done = "", None

    def outcome(status: int | None, kind: str, detail: str = "") -> Outcome:
        return Outcome(user, turn, round(started, 3), status, ttft, round((time.monotonic() - start) * 1000, 1),
                       done.get("output_tokens") if done else None, kind, detail[:200], model,
                       done.get("model") if done else None,
                       (done.get("fallback_reason") or "yes") if done and done.get("fallback") else None)

    try:
        async with asyncio.timeout(timeout_s):
            async with client.stream("POST", url + path, json=body) as r:
                if r.status_code != 200:
                    await r.aread()
                    kind = kind_for(r.status_code, r.text)
                    return outcome(r.status_code, kind, r.text), ""
                async for line in r.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    event = json.loads(line[6:])
                    if event.get("type") == "delta":
                        if ttft is None:
                            ttft = round((time.monotonic() - start) * 1000, 1)
                        text += event.get("text") or event.get("content") or ""
                    elif event.get("type") == "done":
                        done = event
                    elif event.get("type") == "error":
                        return outcome(200, "stream_error", json.dumps(event)), ""
                if done is None:
                    return outcome(200, "stream_error", "stream ended without a done event"), ""
                return outcome(200, "ok"), text
    except TimeoutError:
        return outcome(None, "timeout", "no complete answer in {:.0f} s".format(timeout_s)), ""
    except httpx.HTTPError as exc:
        return outcome(None, "client_error", "{}: {}".format(type(exc).__name__, exc)), ""


def kind_for(status: int, body: str) -> str:
    """429 limit=overloaded is admission (the service is full); any other 429 is this user's limit."""
    if status != 429:
        return "http_error"
    try:
        doc = json.loads(body)
    except ValueError:
        return "rate_limited"
    return "overloaded" if isinstance(doc, dict) and "overloaded" in (doc.get("error"), doc.get("limit")) \
        else "rate_limited"


def ui_model(requested: str, me: dict[str, Any]) -> str:
    """frontend/src/lib/settings.ts effectiveModel: smart only where this deployment has a smart pool."""
    if requested != "smart":
        return "fast"
    smart = next((m for m in me.get("models", []) if m.get("id") == "smart"), None)
    return "smart" if smart and smart.get("reason") != "not_configured" else "fast"


def ui_max_tokens(wanted: int, me: dict[str, Any]) -> int:
    """settings.ts effectiveMaxTokens: never above the gateway's cap."""
    cap = (me.get("caps") or {}).get("max_output_tokens")
    return min(wanted, cap) if cap else wanted


async def ui_side_request(client: httpx.AsyncClient, url: str, user: str, turn: int, path: str
                          ) -> Outcome | None:
    """A non-model GET the UI makes; an Outcome only when it fails."""
    start, started = time.monotonic(), time.time()
    try:
        r = await client.get(url + path)
        if r.is_success:
            return None
        status, kind, detail = r.status_code, kind_for(r.status_code, r.text), r.text
    except httpx.HTTPError as exc:
        status, kind, detail = None, "client_error", "{}: {}".format(type(exc).__name__, exc)
    label = "GET " + path.split("?")[0]
    return Outcome(user, turn, round(started, 3), status, None, round((time.monotonic() - start) * 1000, 1),
                   None, kind, detail[:200], side=label)


async def ui_create_conversation(client: httpx.AsyncClient, url: str, user: str, turn: int
                                 ) -> tuple[str | None, Outcome | None]:
    """POST /v1/conversations as the UI does: (id, None), or (None, a failed side request)."""
    start, started = time.monotonic(), time.time()
    try:
        r = await client.post(url + "/v1/conversations", json={"title": ""})
        if r.is_success:
            return r.json()["id"], None
        status, kind, detail = r.status_code, kind_for(r.status_code, r.text), r.text
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        status, kind, detail = None, "client_error", "{}: {}".format(type(exc).__name__, exc)
    return None, Outcome(user, turn, round(started, 3), status, None, round((time.monotonic() - start) * 1000, 1),
                         None, kind, detail[:200], side="POST /v1/conversations")


def credentials(args: argparse.Namespace) -> list[str]:
    keys = [k for k in (args.api_keys or "").split(",") if k]
    if args.token_file:
        keys += [line.strip() for line in Path(args.token_file).read_text().splitlines() if line.strip()]
    return keys


async def user_loop(i: int, url: str, args: argparse.Namespace, deadline: float, rng: random.Random,
                    results: list[Outcome], log) -> None:
    user = "{}-{}".format(args.user_prefix, i)
    history: list[dict[str, str]] = []
    await asyncio.sleep(rng.uniform(0, args.think_min_s))  # users do not all start in the same second
    turn = 0
    keys = credentials(args)
    headers = {"Authorization": "Bearer " + keys[(i - 1) % len(keys)]} if keys else {}
    async with httpx.AsyncClient(timeout=httpx.Timeout(args.timeout_s, connect=10.0), headers=headers) as client:
        model, max_tokens, conv = args.model, args.max_tokens, None
        if args.api == "ui":
            me = (await client.get(url + "/v1/me")).raise_for_status().json()
            model, max_tokens = ui_model(args.model or "smart", me), ui_max_tokens(args.max_tokens, me)
            side = await ui_side_request(client, url, user, 0, "/v1/conversations?limit=50")  # the sidebar
            if side:
                results.append(side)
                log(side)
        while time.monotonic() < deadline:
            turn += 1
            if not history or len(history) >= 2 * args.max_turns:
                history = [{"role": "user", "content": rng.choice(OPENERS)}]
                conv = None
            else:
                history.append({"role": "user", "content": rng.choice(FOLLOW_UPS)})
            path = "/v1/chat"
            if args.api == "ui":
                if conv is None:
                    conv, failed = await ui_create_conversation(client, url, user, turn)
                    if failed is not None:  # recorded like the UI's error card; next turn tries again
                        results.append(failed)
                        log(failed)
                        history = []
                        await asyncio.sleep(rng.uniform(args.think_min_s, args.think_max_s))
                        continue
                path = "/v1/conversations/{}/messages".format(conv)
            out, answer = await one_request(client, url, user, turn, history, max_tokens, model,
                                            args.timeout_s, path)
            results.append(out)
            log(out)
            if args.api == "ui":  # useChat.send's tail: re-read the conversation, then refresh /v1/me
                for side_path in ("/v1/conversations/{}".format(conv), "/v1/me"):
                    side = await ui_side_request(client, url, user, turn, side_path)
                    if side:
                        results.append(side)
                        log(side)
            if out.kind == "ok":
                history.append({"role": "assistant", "content": answer})
            else:
                history, conv = [], None
            think = rng.uniform(args.think_min_s, args.think_max_s)
            if time.monotonic() + think >= deadline:
                break
            await asyncio.sleep(think)


def percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, -(-int(pct * len(ordered)) // 100))
    return ordered[min(rank, len(ordered)) - 1]


def summarize(results: list[Outcome], ttft_p95_limit_ms: float, ttft_graded: bool = True,
              overflow: bool = False) -> dict[str, Any]:
    side = [r for r in results if r.side]
    results = [r for r in results if not r.side]
    kinds: dict[str, int] = {}
    for r in results:
        kinds[r.kind] = kinds.get(r.kind, 0) + 1
    ttfts = [r.ttft_ms for r in results if r.kind == "ok" and r.ttft_ms is not None]
    per_user = {}
    for r in results:
        u = per_user.setdefault(r.user, {"requests": 0, "ok": 0, "rate_limited": 0, "overloaded": 0})
        u["requests"] += 1
        u["ok"] += r.kind == "ok"
        u["rate_limited"] += r.kind == "rate_limited"
        u["overloaded"] += r.kind == "overloaded"
    p95 = percentile(ttfts, 95)
    errors = sum(v for k, v in kinds.items() if k in ("http_error", "stream_error", "client_error"))
    rules = {
        "0 errors": errors == 0,
        "0 failed UI side requests (list, create, reload, /v1/me)": not side,
        "0 timeouts": kinds.get("timeout", 0) == 0,
        "0 per-user 429s": kinds.get("rate_limited", 0) == 0,
        "0 admission 429s (overloaded)": kinds.get("overloaded", 0) == 0,
        "every user got answers": bool(per_user) and all(u["ok"] > 0 for u in per_user.values()),
    }
    if ttft_graded:
        rules["TTFT p95 < {:.0f} ms".format(ttft_p95_limit_ms)] = p95 is not None and p95 < ttft_p95_limit_ms
    totals = [r.total_ms for r in results if r.kind == "ok"]
    answered: dict[str, int] = {}
    for r in results:
        if r.kind == "ok":
            key = r.model_answered or r.model_sent or "fast"
            answered[key] = answered.get(key, 0) + 1
    fallbacks: dict[str, int] = {}
    for r in results:
        if r.fallback:
            fallbacks[r.fallback] = fallbacks.get(r.fallback, 0) + 1
    if overflow:
        rules["overflow happened (>= 1 smart request answered by fast, reason full)"] = fallbacks.get("full", 0) > 0
        rules["no fallback for any reason but full"] = set(fallbacks) <= {"full"}
    return {"requests": len(results), "kinds": kinds, "errors": errors, "per_user": per_user,
            "side_failures": [{"user": r.user, "turn": r.turn, "request": r.side, "status": r.status,
                               "detail": r.detail} for r in side],
            "ttft_ms": {"p50": percentile(ttfts, 50), "p95": p95, "p99": percentile(ttfts, 99),
                        "max": max(ttfts) if ttfts else None},
            "total_ms": {"p50": percentile(totals, 50), "p95": percentile(totals, 95)},
            "models_sent": sorted({r.model_sent or "(none: fast)" for r in results}),
            "answered_by": answered, "fallbacks": fallbacks,
            "rules": rules, "pass": all(rules.values())}


def summary_text(s: dict[str, Any], args: argparse.Namespace) -> str:
    identity = "one credential per user" if credentials(args) else "grader URL"
    lines = ["4-user acceptance test: api {}, {} users, {} s, model {}, max_tokens {}, think {}-{} s, {}".format(
        args.api, args.users, args.duration, args.model or "(default)", args.max_tokens, args.think_min_s,
        args.think_max_s, identity),
        "requests {}  outcomes {}".format(s["requests"], s["kinds"]),
        "model sent {}  answered by {}  fallbacks {}".format(s["models_sent"], s["answered_by"], s["fallbacks"]),
        "TTFT ms p50 {p50} p95 {p95} p99 {p99} max {max}".format(**s["ttft_ms"]),
        "total ms p50 {p50} p95 {p95}".format(**s["total_ms"]),
        "per user: {}".format(s["per_user"]),
        "failed UI side requests: {}".format(len(s["side_failures"]))]
    lines += ["{} {}".format("PASS" if ok else "FAIL", rule) for rule, ok in s["rules"].items()]
    if args.ttft_record_only or getattr(args, "overflow", False):
        lines.append("RECORDED (not graded) TTFT p95 {} ms".format(s["ttft_ms"]["p95"]))
    lines.append("RESULT: {}".format("PASS" if s["pass"] else "FAIL"))
    return "\n".join(lines) + "\n"


async def run(args: argparse.Namespace) -> dict[str, Any]:
    url = args.url.rstrip("/")
    deadline = time.monotonic() + args.duration
    results: list[Outcome] = []
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    jsonl = (out / "requests.jsonl").open("w")

    def log(o: Outcome) -> None:
        jsonl.write(redact(json.dumps(asdict(o))) + "\n")
        jsonl.flush()
        print("{:<10} turn {:>2} {:<12} ttft {:>7} ms total {:>8} ms tokens {} {}".format(
            o.user, o.turn, o.kind, str(o.ttft_ms), o.total_ms, o.output_tokens,
            redact(((o.side + ": ") if o.side else "") + o.detail)), flush=True)

    rng = random.Random(args.seed)
    await asyncio.gather(*[user_loop(i, url, args, deadline, random.Random(rng.random()), results, log)
                           for i in range(1, args.users + 1)])
    jsonl.close()
    return summarize(results, args.ttft_p95_ms, ttft_graded=not (args.ttft_record_only or args.overflow),
                     overflow=args.overflow)


def main(argv: list[str] | None = None) -> int:
    default_url = "http://" + os.environ["ALB_DNS"] if os.environ.get("ALB_DNS") else "http://127.0.0.1:8080"
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=default_url, help="base URL (the grader URL: http://host/g/<token>)")
    ap.add_argument("--users", type=int, default=4)
    ap.add_argument("--duration", type=float, default=600.0, help="seconds")
    ap.add_argument("--think-min-s", type=float, default=15.0)
    ap.add_argument("--think-max-s", type=float, default=45.0)
    ap.add_argument("--max-tokens", type=int, default=256)
    ap.add_argument("--max-turns", type=int, default=3, help="turns per conversation before a new one")
    ap.add_argument("--model", choices=("fast", "smart"), default=None,
                    help="chat api: omit = the gateway default (fast); ui api: the UI setting (default smart)")
    ap.add_argument("--timeout-s", type=float, default=180.0, help="per request (Artillery uses 180)")
    ap.add_argument("--ttft-p95-ms", type=float, default=1000.0)
    ap.add_argument("--overflow", action="store_true",
                    help="more users than smart slots: smart-busy answers by fast (reason full) are expected; "
                         "TTFT recorded only")
    ap.add_argument("--ttft-record-only", action="store_true",
                    help="report TTFT p95 but do not grade it (the fast CPU pool run)")
    ap.add_argument("--user-prefix", default="accept")
    ap.add_argument("--api", choices=("chat", "ui"), default="chat",
                    help="chat = POST /v1/chat (professor contract); ui = what the chat UI sends")
    ap.add_argument("--token-file", default=os.environ.get("ACCEPT_TOKEN_FILE", ""),
                    help="file with one bearer token (access token or API key) per line, one per user")
    ap.add_argument("--api-keys", default=os.environ.get("ACCEPT_API_KEYS", ""),
                    help="comma-separated, one per user (default env ACCEPT_API_KEYS); never written to results")
    ap.add_argument("--seed", type=int, default=7375)
    ap.add_argument("--out", default="results/acceptance")
    args = ap.parse_args(argv)
    creds = credentials(args)
    if creds and len(creds) < args.users:
        # Two simulated users on one account share its rate limits: the per-user result would lie.
        print("need one credential per user: {} users, {} credentials".format(args.users, len(creds)), file=sys.stderr)
        return 2
    summary = asyncio.run(run(args))
    text = summary_text(summary, args)
    out = Path(args.out)
    (out / "summary.json").write_text(json.dumps({"url": redact(args.url), **summary}, indent=2) + "\n")
    (out / "summary.txt").write_text(text)
    print("\n" + text, end="")
    return 0 if summary["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
