#!/usr/bin/env bash
# Phase 7a (optional, partner's Mac): raw llama.cpp speed and perplexity per model,
# outside the gateway. Needs a native llama.cpp build (llama-bench, llama-perplexity
# on PATH, e.g. `brew install llama.cpp`) and the GGUFs in models/.
#
#   eval/llama_bench.sh                 2B, 4B, 9B
#   MODELS="Qwen3.5-2B-Q4_K_M.gguf" eval/llama_bench.sh
#
# Perplexity text: wikitext-2-raw test split. Download it once yourself (a few MB)
# and pass its path: PPL_TEXT=/path/to/wiki.test.raw. Without it, perplexity is skipped.
# Output: results/eval/llama-bench/<hostname>/  (bench JSON + perplexity logs + versions)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MODELS="${MODELS:-Qwen3.5-2B-Q4_K_M.gguf Qwen3.5-4B-Q4_K_M.gguf Qwen3.5-9B-Q4_K_M.gguf}"
OUT="${ROOT}/results/eval/llama-bench/$(hostname -s)"
PPL_CHUNKS="${PPL_CHUNKS:-40}"   # 40 x 512-token chunks: minutes, not hours
mkdir -p "${OUT}"
command -v llama-bench >/dev/null || { echo "llama-bench not on PATH"; exit 1; }
{ uname -a; llama-bench --version 2>&1 | head -3; sysctl -n machdep.cpu.brand_string 2>/dev/null || true; } > "${OUT}/versions.txt"
for m in ${MODELS}; do
  path="${ROOT}/models/${m}"
  test -f "${path}" || { echo "skip ${m}: not in models/"; continue; }
  echo "== ${m}: llama-bench (pp512, tg128, 3 reps)"
  llama-bench -m "${path}" -p 512 -n 128 -r 3 -o json > "${OUT}/bench-${m%.gguf}.json"
  if [ -n "${PPL_TEXT:-}" ]; then
    echo "== ${m}: llama-perplexity (${PPL_CHUNKS} chunks of ${PPL_TEXT})"
    llama-perplexity -m "${path}" -f "${PPL_TEXT}" --chunks "${PPL_CHUNKS}" -c 512 > "${OUT}/ppl-${m%.gguf}.log" 2>&1
    grep -E "Final estimate" "${OUT}/ppl-${m%.gguf}.log" || tail -2 "${OUT}/ppl-${m%.gguf}.log"
  fi
done
echo "results in ${OUT}"
