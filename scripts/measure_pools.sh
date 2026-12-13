#!/usr/bin/env bash
# Phase 6: measure the fast and smart pools on the local stack (make up SMART=1).
#
# For each smart slot count (default 1 2 4): recreate inference-smart AND the
# gateway with INFERENCE_SLOTS_SMART=N (the gateway's admission limit must match
# the server, or the extra requests fall back to fast), time the model load,
# measure smart alone and fast alone through the gateway, record memory. Then a
# mixed run: both pools at full load at the same time (they share the CPU).
#
#   API_KEY=... scripts/measure_pools.sh [results/local-pools] [1 2 4] [mixed slots]
#
# API_KEY: a grader/admin key (scripts/mint_api_key.py), so rate limits do not
# shape the numbers. Output: one folder per run with measure.txt, measure.json,
# memory.txt; load-times.txt (appended); logs/up-smart-N.log (ASCII only).
# Non-streaming smart answers under load take > 60 s on a 4-core CPU: run with
# ALB_IDLE_TIMEOUT_S=180 (as Scenario B) or the public ALB cuts them (Scenario C).
set -euo pipefail

OUT=${1:-results/local-pools}
SLOT_COUNTS=${2:-"1 2 4"}
MIXED_SLOTS=${3:-2}
PY=${PYTHON:-.venv/bin/python}
URL=$($PY scripts/local_stack.py url)
SMART_URL=$($PY scripts/local_stack.py smart-url)
FAST_SLOTS=${INFERENCE_SLOTS:-4}
MAX_TOKENS=${MAX_TOKENS:-200}
REPEATS=${REPEATS:-3}

: "${API_KEY:?export API_KEY (grader or admin key) first}"
export API_KEY
mkdir -p "$OUT"

memory() {
  docker stats --no-stream --format '{{.Name}} {{.MemUsage}} {{.CPUPerc}}' \
    | grep -E 'inference|gateway' || true
}

restart_smart() {  # $1 = smart slots; prints seconds until the model answers /health
  local slots=$1 start end
  start=$(date +%s)
  mkdir -p "$OUT/logs"
  # compose prints progress glyphs; keep the log ASCII (repo rule)
  INFERENCE_SLOTS_SMART=$slots make --no-print-directory up SMART=1 2>&1 \
    | LC_ALL=C tr -cd '\11\12\15\40-\176' > "$OUT/logs/up-smart-$slots.log"
  # make up already waited for health; measure the model load itself from the
  # inference-smart log (container start -> server listening).
  end=$(date +%s)
  local started listening
  started=$(docker inspect -f '{{.State.StartedAt}}' final-project-inference-smart-1)
  # llama-server prefixes each line with its uptime (M.SS.mmm.uuu): the "model loaded" line's is the load time
  listening=$(docker logs final-project-inference-smart-1 2>&1 | grep -m1 "model loaded" | awk '{print $1}' || true)
  echo "$(date -u +%FT%TZ) smart slots=$slots alb_idle_timeout_s=${ALB_IDLE_TIMEOUT_S:-env} make-up-to-ready=$((end - start))s container_started=$started model_loaded_at_uptime=${listening:-unknown}" \
    | tee -a "$OUT/load-times.txt"
  docker exec final-project-gateway-1 printenv INFERENCE_SLOTS_SMART | grep -qx "$slots" \
    || { echo "gateway INFERENCE_SLOTS_SMART is not $slots" >&2; exit 1; }
}

measure() {  # $1 = run dir, $2 = model, $3 = slots
  local dir="$OUT/$1"
  mkdir -p "$dir"
  $PY scripts/measure_throughput.py --url "$URL" --slots "$3" --model "$2" \
    --max-tokens "$MAX_TOKENS" --repeats "$REPEATS" --json "$dir/measure.json" | tee "$dir/measure.txt"
  memory > "$dir/memory.txt"
}

for n in $SLOT_COUNTS; do
  restart_smart "$n"
  curl -sf "$SMART_URL/health" > /dev/null
  measure "smart-slots$n" smart "$n"
  measure "fast-slots$FAST_SLOTS-with-smart$n-idle" fast "$FAST_SLOTS"
done

# Mixed: both pools saturated at once; on one CPU they compete for the cores.
restart_smart "$MIXED_SLOTS"
mkdir -p "$OUT/mixed-smart$MIXED_SLOTS"
measure "mixed-smart$MIXED_SLOTS/fast" fast "$FAST_SLOTS" &
fast_pid=$!
measure "mixed-smart$MIXED_SLOTS/smart" smart "$MIXED_SLOTS"
wait "$fast_pid"
echo "done: $OUT"
