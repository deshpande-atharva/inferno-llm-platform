#!/usr/bin/env bash
# Phase 7a: start/stop the LLM judge (Qwen3.5-9B Q4_K_M) on a bare llama-server.
# Same pinned llama.cpp build as services/inference (server-b12973). Run it with
# the local stack DOWN: the 9B needs ~7 GB and WSL has 12 GB.
#   eval/judge_server.sh start | stop | status
set -euo pipefail
NAME=inferno-eval-judge
IMAGE=ghcr.io/ggml-org/llama.cpp:server-b12973
PORT="${JUDGE_PORT:-8083}"
MODEL_FILE="${JUDGE_MODEL_FILE:-Qwen3.5-9B-Q4_K_M.gguf}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

case "${1:-}" in
  start)
    test -f "${ROOT}/models/${MODEL_FILE}" || { echo "missing models/${MODEL_FILE}"; exit 1; }
    docker rm -f "${NAME}" >/dev/null 2>&1 || true
    # temperature 0 here AND in every request; one slot: verdicts are sequential.
    docker run -d --name "${NAME}" --platform=linux/amd64 -p "127.0.0.1:${PORT}:8080" \
      -v "${ROOT}/models:/models:ro" --cpus "${JUDGE_CPUS:-4}" --memory "${JUDGE_MEMORY:-9g}" \
      "${IMAGE}" --model "/models/${MODEL_FILE}" --host 0.0.0.0 --port 8080 \
      --parallel 1 --ctx-size 4096 --threads "${JUDGE_THREADS:-4}" --jinja \
      --temp 0 --top-k 1 --seed 7375 --chat-template-kwargs '{"enable_thinking":false}' >/dev/null
    echo "waiting for the judge on :${PORT} (model load)..."
    for _ in $(seq 1 180); do
      if curl -fsS "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then echo "judge ready"; exit 0; fi
      if ! docker ps -q -f "name=^${NAME}$" | grep -q .; then docker logs --tail 30 "${NAME}"; exit 1; fi
      sleep 2
    done
    echo "judge not ready after 360 s"; exit 1 ;;
  stop) docker rm -f "${NAME}" >/dev/null 2>&1 && echo "judge stopped" || echo "judge not running" ;;
  status) docker ps -f "name=^${NAME}$" --format '{{.Names}} {{.Status}}' ;;
  *) echo "usage: $0 start|stop|status"; exit 2 ;;
esac
