#!/bin/sh
# Start llama-server with settings taken from environment variables, so every
# knob is visible in the ECS task definition and in your spec.
# GPU variant (services/inference_gpu): identical to services/inference/entrypoint.sh
# except the GPU lines (LLAMA_N_GPU_LAYERS); scripts/tests/test_inference_gpu.py
# keeps the two in step.
set -e

MODEL_PATH="${MODEL_PATH:-/models/model.gguf}"
LLAMA_PARALLEL="${LLAMA_PARALLEL:-4}"
LLAMA_CTX="${LLAMA_CTX:-8192}"
LLAMA_THREADS="${LLAMA_THREADS:-4}"
LLAMA_PORT="${LLAMA_PORT:-8080}"
LLAMA_N_GPU_LAYERS="${LLAMA_N_GPU_LAYERS:-99}"  # GPU: layers offloaded to VRAM (99 = all)

echo "{\"component\":\"inference\",\"event\":\"starting\",\"parallel\":${LLAMA_PARALLEL},\"ctx_total\":${LLAMA_CTX},\"ctx_per_slot\":$((LLAMA_CTX / LLAMA_PARALLEL)),\"threads\":${LLAMA_THREADS},\"n_gpu_layers\":${LLAMA_N_GPU_LAYERS}}"  # GPU

# --parallel  : number of decode slots (concurrent requests actually generating)
# --ctx-size  : TOTAL context, divided evenly across slots
# --metrics   : Prometheus endpoint at /metrics (gateway polls it)
# --jinja     : use the model's own chat template (needed for Qwen3.5)
# sampling    : publisher-recommended defaults for non-thinking mode; a
#               request can still override them (the gateway sends temperature)
# thinking    : OFF by default. Some builds enable it for Qwen3.5 otherwise.
#               A request can turn it on (Break Scenario F)
exec /app/llama-server \
  --model "${MODEL_PATH}" \
  --host 0.0.0.0 \
  --port "${LLAMA_PORT}" \
  --parallel "${LLAMA_PARALLEL}" \
  --ctx-size "${LLAMA_CTX}" \
  --threads "${LLAMA_THREADS}" \
  --n-gpu-layers "${LLAMA_N_GPU_LAYERS}" \
  --metrics \
  --jinja \
  --temp 0.7 --top-p 0.8 --top-k 20 --min-p 0.0 \
  --chat-template-kwargs '{"enable_thinking":false}' \
  ${LLAMA_EXTRA_ARGS}
