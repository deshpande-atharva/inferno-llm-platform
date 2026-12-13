#!/bin/sh
# Start llama-server with settings taken from environment variables, so every
# knob is visible in the ECS task definition and in your spec.
# GPU variant (services/inference_gpu): identical to services/inference/entrypoint.sh
# except the GPU lines (LLAMA_N_GPU_LAYERS); scripts/tests/test_inference_gpu.py
# keeps the two in step.
#
# Warm-up (SPEC inference_warmup, LLAMA_WARMUP=1): before the real server
# listens, the SAME binary with the SAME arguments runs on 127.0.0.1 only,
# answers one short generation, and is stopped. Only then does the real server
# start on 0.0.0.0, so no health check (ALB, gateway, Docker) can pass before a
# generation has completed. On GPU this moves the one-time CUDA kernel JIT
# (116 s on a T4, AWS smoke test 2026-12-13) out of the first user's request:
# the compiled kernels persist in ~/.nv/ComputeCache and the real server reuses
# them. On CPU it pages the model in (Fargate first request: 1.6 s TTFT vs
# 0.19 s warm). A warm-up that fails exits non-zero: ECS replaces the task
# rather than serving a server that cannot generate.
set -e

MODEL_PATH="${MODEL_PATH:-/models/model.gguf}"
LLAMA_PARALLEL="${LLAMA_PARALLEL:-4}"
LLAMA_CTX="${LLAMA_CTX:-8192}"
LLAMA_THREADS="${LLAMA_THREADS:-4}"
LLAMA_PORT="${LLAMA_PORT:-8080}"
LLAMA_N_GPU_LAYERS="${LLAMA_N_GPU_LAYERS:-99}"  # GPU: layers offloaded to VRAM (99 = all)
LLAMA_SERVER_BIN="${LLAMA_SERVER_BIN:-/app/llama-server}"
LLAMA_WARMUP="${LLAMA_WARMUP:-1}"                      # 1 = warm up before serving, 0 = off
LLAMA_WARMUP_PORT="${LLAMA_WARMUP_PORT:-18080}"        # loopback only
LLAMA_WARMUP_TIMEOUT_S="${LLAMA_WARMUP_TIMEOUT_S:-600}"  # load + one generation
INFERENCE_POOL="${INFERENCE_POOL:-fast}"               # metric dimension Pool
METRIC_NAMESPACE="${METRIC_NAMESPACE:-INFO7375/LLM}"
case "${LLAMA_WARMUP}" in 1|true) LLAMA_WARMUP=1 ;; *) LLAMA_WARMUP=0 ;; esac  # SPEC inference_warmup=true|false

echo "{\"component\":\"inference\",\"event\":\"starting\",\"parallel\":${LLAMA_PARALLEL},\"ctx_total\":${LLAMA_CTX},\"ctx_per_slot\":$((LLAMA_CTX / LLAMA_PARALLEL)),\"threads\":${LLAMA_THREADS},\"n_gpu_layers\":${LLAMA_N_GPU_LAYERS},\"warmup\":${LLAMA_WARMUP}}"  # GPU

# --parallel  : number of decode slots (concurrent requests actually generating)
# --ctx-size  : TOTAL context, divided evenly across slots
# --metrics   : Prometheus endpoint at /metrics (gateway polls it)
# --jinja     : use the model's own chat template (needed for Qwen3.5)
# sampling    : publisher-recommended defaults for non-thinking mode; a
#               request can still override them (the gateway sends temperature)
# thinking    : OFF by default. Some builds enable it for Qwen3.5 otherwise.
#               A request can turn it on (Break Scenario F)
# Host and port are added per start (warm-up: loopback; real: 0.0.0.0).
set -- \
  --model "${MODEL_PATH}" \
  --parallel "${LLAMA_PARALLEL}" \
  --ctx-size "${LLAMA_CTX}" \
  --threads "${LLAMA_THREADS}" \
  --n-gpu-layers "${LLAMA_N_GPU_LAYERS}" \
  --metrics \
  --jinja \
  --temp 0.7 --top-p 0.8 --top-k 20 --min-p 0.0 \
  --chat-template-kwargs '{"enable_thinking":false}'
# shellcheck disable=SC2086  # LLAMA_EXTRA_ARGS is a word list on purpose
set -- "$@" ${LLAMA_EXTRA_ARGS}

# ONE clock for every warm-up duration and the deadline: monotonic milliseconds
# (CLOCK_MONOTONIC; never stepped by NTP). Not `date`: it reads the wall clock,
# and uutils date (Ubuntu 26.04's coreutils) prints a wrong %3N whenever the
# nanoseconds have a leading zero (0.0017 s -> "179"), which made generate_s
# negative in CI. The wall clock is read once, for the EMF Timestamp only.
mono_ms() { python3 -c 'import time; print(time.monotonic_ns() // 1000000)'; }
wall_ms() { python3 -c 'import time; print(time.time_ns() // 1000000)'; }
seconds() { awk "BEGIN{printf \"%.1f\", $1 / 1000}"; }  # ms (integer) -> s, 1 decimal
event() { echo "{\"component\":\"inference\",\"event\":\"$1\"$2}"; }

if [ "${LLAMA_WARMUP}" = "1" ]; then
  t0=$(mono_ms)
  deadline=$(( t0 + LLAMA_WARMUP_TIMEOUT_S * 1000 ))
  "${LLAMA_SERVER_BIN}" "$@" --host 127.0.0.1 --port "${LLAMA_WARMUP_PORT}" &
  warm_pid=$!
  # PID 1 is this shell until the exec below: pass a task stop on to the warm-up server.
  trap 'kill -TERM "${warm_pid}" 2>/dev/null; exit 143' TERM INT
  fail() {
    event "warmup_failed" ",\"reason\":\"$1\",\"elapsed_ms\":$(( $(mono_ms) - t0 ))"
    kill -TERM "${warm_pid}" 2>/dev/null || true
    exit 1
  }
  url="http://127.0.0.1:${LLAMA_WARMUP_PORT}"
  # llama-server answers /health with 503 while the model loads.
  until curl -fsS -o /dev/null -m 5 "${url}/health" 2>/dev/null; do
    kill -0 "${warm_pid}" 2>/dev/null || fail "server_exited"
    [ "$(mono_ms)" -lt "${deadline}" ] || fail "load_timeout"
    sleep 1
  done
  t_loaded=$(mono_ms)
  # ~60 prompt tokens (prompt-processing kernels) + 8 generated (decode kernels).
  body='{"messages":[{"role":"user","content":"Warm-up request sent by the container before it accepts traffic. Read this sentence, then reply with a short greeting of no more than five words, and nothing else. The purpose is to run prompt processing and decoding once."}],"max_tokens":8,"temperature":0}'
  left_ms=$(( deadline - $(mono_ms) ))
  [ "${left_ms}" -gt 0 ] || fail "load_timeout"
  curl -fsS -o /dev/null -m "$(( (left_ms + 999) / 1000 ))" -H 'Content-Type: application/json' -d "${body}" \
    "${url}/v1/chat/completions" || fail "generation_failed"
  t_done=$(mono_ms)
  kill -TERM "${warm_pid}" 2>/dev/null || true
  wait "${warm_pid}" 2>/dev/null || true
  trap - TERM INT
  jit_mb=$(du -sm "${HOME:-/root}/.nv/ComputeCache" 2>/dev/null | cut -f1)
  # Integer ms differences of one monotonic clock: load + generate = total, all >= 0.
  load_s=$(seconds $(( t_loaded - t0 )))
  gen_s=$(seconds $(( t_done - t_loaded )))
  total_s=$(seconds $(( t_done - t0 )))
  event "warmup_done" ",\"load_s\":${load_s},\"generate_s\":${gen_s},\"total_s\":${total_s},\"jit_cache_mb\":${jit_mb:-0}"
  # CloudWatch Embedded Metric Format (same shape as the gateway's emit_metrics).
  echo "{\"_aws\":{\"Timestamp\":$(wall_ms),\"CloudWatchMetrics\":[{\"Namespace\":\"${METRIC_NAMESPACE}\",\"Dimensions\":[[\"Service\",\"Pool\"]],\"Metrics\":[{\"Name\":\"WarmupSeconds\",\"Unit\":\"Seconds\"},{\"Name\":\"WarmupGenerateSeconds\",\"Unit\":\"Seconds\"}]}]},\"Service\":\"inference\",\"Pool\":\"${INFERENCE_POOL}\",\"WarmupSeconds\":${total_s},\"WarmupGenerateSeconds\":${gen_s}}"
fi

exec "${LLAMA_SERVER_BIN}" "$@" --host 0.0.0.0 --port "${LLAMA_PORT}"
