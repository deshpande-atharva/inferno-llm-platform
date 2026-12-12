#!/usr/bin/env bash
# Smoke test for a running local stack (lecture 1, Parts 2 and 3).
#
#   bash scripts/smoke_local.sh [BASE_URL]      default: http://127.0.0.1:8000
#
# Checks, all through the gateway:
#   1. GET  /health
#   2. POST /v1/chat, non-stream: text is non-empty, contract fields present
#   3. POST /v1/chat, stream: prints the first 5 SSE lines, needs a "done" event
#   4. llama-server /metrics: llamacpp:requests_processing and requests_deferred exist
#   5. llama-server /slots: one line per slot
#   6. 4 parallel non-stream chats, with per-request and wall-clock timings
# Exits non-zero on the first failure. Needs curl and python3.
#
# Auth (Phase 3a): API_KEY, when set, is sent as Authorization: Bearer on chats
# (needed with AUTH_MODE=api_key). Steps 4-5 read llama-server directly at
# SMOKE_INFERENCE_URL (default http://127.0.0.1:8081, the local inference
# container), because the gateway's /debug endpoints are off by default. With
# ADMIN_API_KEY set (and EXPOSE_DEBUG=true) they go through the gateway's
# /debug/metrics and /debug/slots with that admin key instead.
set -euo pipefail

BASE_URL="${1:-http://127.0.0.1:8000}"
BASE_URL="${BASE_URL%/}"
TIMEOUT_S="${SMOKE_TIMEOUT_S:-120}"
TMP="$(mktemp -d)"
AUTH=()
[ -n "${API_KEY:-}" ] && AUTH=(-H "Authorization: Bearer ${API_KEY}")
if [ -n "${ADMIN_API_KEY:-}" ]; then
    INTERNALS_URL="${BASE_URL}/debug"
    ADMIN=(-H "Authorization: Bearer ${ADMIN_API_KEY}")
else
    INTERNALS_URL="${SMOKE_INFERENCE_URL:-http://127.0.0.1:8081}"
    ADMIN=()
fi
trap 'rm -rf "$TMP"' EXIT

fail() { echo "FAIL: $*" >&2; exit 1; }
step() { echo; echo "== $*"; }

chat_body() {
    # $1 = prompt, $2 = max_tokens, $3 = stream (true|false)
    python3 -c 'import json,sys; print(json.dumps({"messages":[{"role":"user","content":sys.argv[1]}],"max_tokens":int(sys.argv[2]),"stream":sys.argv[3]=="true","user_id":"smoke"}))' "$1" "$2" "$3"
}

echo "Smoke test against ${BASE_URL}"

# 1. Gateway health -----------------------------------------------------------
step "1. GET /health"
code=$(curl -sS -o "$TMP/health" -w '%{http_code}' --max-time 10 "${BASE_URL}/health") \
    || fail "gateway unreachable at ${BASE_URL}"
cat "$TMP/health"; echo
[ "$code" = "200" ] || fail "/health returned HTTP ${code}"

# 2. Non-stream chat ----------------------------------------------------------
step "2. POST /v1/chat (non-stream)"
code=$(curl -sS -o "$TMP/chat" -w '%{http_code}' --max-time "$TIMEOUT_S" \
    -H 'Content-Type: application/json' "${AUTH[@]}" \
    -d "$(chat_body 'Explain a cache in one sentence.' 60 false)" \
    "${BASE_URL}/v1/chat") || fail "non-stream chat request failed"
[ "$code" = "200" ] || { cat "$TMP/chat"; echo; fail "non-stream chat returned HTTP ${code}"; }
python3 - "$TMP/chat" <<'PY' || fail "non-stream chat response is not valid"
import json, sys
d = json.load(open(sys.argv[1]))
need = ["text", "output_tokens", "ttft_ms", "total_ms", "tokens_per_second", "thinking_tokens", "blocked"]
missing = [k for k in need if k not in d]
if missing:
    sys.exit("missing fields: %s" % missing)
if not d["text"].strip():
    sys.exit("empty text (thinking mode on?)")
print("text: %r" % d["text"])
print("output_tokens=%s ttft_ms=%s total_ms=%s tokens_per_second=%s thinking_tokens=%s blocked=%s" % (
    d["output_tokens"], d["ttft_ms"], d["total_ms"], d["tokens_per_second"], d["thinking_tokens"], d["blocked"]))
PY

# 3. Stream chat --------------------------------------------------------------
step "3. POST /v1/chat (stream), first 5 SSE lines"
curl -sSN --max-time "$TIMEOUT_S" -H 'Content-Type: application/json' "${AUTH[@]}" \
    -d "$(chat_body 'Count to five.' 40 true)" \
    "${BASE_URL}/v1/chat" > "$TMP/stream" || fail "stream chat request failed"
grep '^data: ' "$TMP/stream" | head -5
echo "... ($(grep -c '^data: ' "$TMP/stream") events total)"
if grep -q '"type": "error"' "$TMP/stream"; then
    grep '"type": "error"' "$TMP/stream"; fail "stream returned an error event"
fi
grep -q '"type": "delta"' "$TMP/stream" || fail "stream had no delta events"
grep '"type": "done"' "$TMP/stream" || fail "stream had no done event"

# 4. llama-server metrics -----------------------------------------------------
step "4. GET ${INTERNALS_URL}/metrics (llamacpp gauges)"
curl -sSf --max-time 10 "${ADMIN[@]}" "${INTERNALS_URL}/metrics" > "$TMP/metrics" || fail "metrics request failed"
for m in llamacpp:requests_processing llamacpp:requests_deferred; do
    grep -E "^${m} " "$TMP/metrics" || fail "metric ${m} not found"
done

# 5. Slots --------------------------------------------------------------------
step "5. GET ${INTERNALS_URL}/slots"
curl -sSf --max-time 10 "${ADMIN[@]}" "${INTERNALS_URL}/slots" > "$TMP/slots" || fail "slots request failed"
python3 - "$TMP/slots" <<'PY' || fail "slots response is not a slot list"
import json, sys
slots = json.load(open(sys.argv[1]))
if not isinstance(slots, list) or not slots:
    sys.exit("expected a non-empty list, got: %r" % (slots,))
for s in slots:
    print("slot %s: %s, n_ctx=%s" % (s["id"], "busy" if s.get("is_processing") else "idle", s.get("n_ctx")))
print("%d slots" % len(slots))
PY

# 6. Parallel chats -----------------------------------------------------------
step "6. 4 parallel chats (max_tokens=60)"
start_ns=$(date +%s%N)
pids=()
for i in 1 2 3 4; do
    curl -sS -o "$TMP/par$i" -w "%{http_code} %{time_total}\n" --max-time "$TIMEOUT_S" \
        -H 'Content-Type: application/json' "${AUTH[@]}" \
        -d "$(chat_body "Name one benefit of load balancing (answer $i)." 60 false)" \
        "${BASE_URL}/v1/chat" > "$TMP/par$i.meta" &
    pids+=($!)
done
rc=0
for p in "${pids[@]}"; do wait "$p" || rc=1; done
wall_ms=$(( ($(date +%s%N) - start_ns) / 1000000 ))
for i in 1 2 3 4; do
    read -r code t < "$TMP/par$i.meta" || code="none"
    toks=$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print("tokens=%s ttft_ms=%s tok/s=%s" % (d.get("output_tokens"), d.get("ttft_ms"), d.get("tokens_per_second")))' "$TMP/par$i" 2>/dev/null || echo "unparseable body")
    echo "request $i: HTTP ${code}, ${t:-?}s, ${toks}"
    [ "$code" = "200" ] || rc=1
done
echo "wall clock: ${wall_ms} ms for 4 requests"
[ "$rc" = "0" ] || fail "one or more parallel chats failed"

echo
echo "PASS: all smoke checks passed against ${BASE_URL}"
